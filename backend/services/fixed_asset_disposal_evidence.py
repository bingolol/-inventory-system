"""Read-only original fixed asset disposal evidence owned by the asset domain.

Shared by asset write/replay and the bank/impact readback adapters. Existing
asset-card and exact voucher/bank receipt proofs are separate. These functions
consume explicitly nominated source facts in one account; they do not create
or correct assets, journal entries, bank transactions, or permissions.
"""
from collections import defaultdict
from decimal import Decimal

import models
from account_codes import BANK_DEPOSITS
from domain.ledger_sign import signed_by_side
from enums import TransactionType
from services.general_ledger_identity import get_existing_ledger_id
from lineage import reads
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType


def read_disposal_asset_presence(db, account_id, asset_ids):
    """Return existing and disposed source IDs from one account, in bounded batches.

    This is an asset-card projection, not a verified receipt. The bank caller
    supplies only explicitly linked asset IDs and must require receipt proof
    separately before reporting a voucher.
    """
    existing_asset_ids, disposed_asset_ids = set(), set()
    # A page can hold up to 1000 rows; keep SQLite bind counts bounded.
    for start in range(0, len(asset_ids), 500):
        batch = sorted(asset_ids)[start:start + 500]
        found = db.query(models.FixedAsset.id, models.FixedAsset.status).filter(
            models.FixedAsset.account_id == account_id, models.FixedAsset.id.in_(batch)).all()
        existing_asset_ids.update(asset_id for asset_id, _ in found)
        disposed_asset_ids.update(asset_id for asset_id, status in found if status == "报废")
    return existing_asset_ids, disposed_asset_ids


def _disposal_receipt_from_evidence(asset_id, amount, disposal_date, bank_account_id,
                                   moves, reversed_ids, bank_lines, txs):
    """The same exact original-source predicate for replay and every readback."""
    if len(moves) != 1 or moves[0].date_l1 != disposal_date:
        return None
    move = moves[0]
    if move.id in reversed_ids:
        return None
    if sum((signed_by_side(row.debit_l2, row.credit_l2, "net")
            for row in bank_lines.get(move.id, ())), Decimal("0")) != amount:
        return None
    if amount == 0:
        if txs:
            return None
        bank_tx_id = None
    else:
        if not (len(txs) == 1 and txs[0].bank_account_id == bank_account_id
                and txs[0].transaction_type == TransactionType.INFLOW
                and txs[0].amount_l1 == amount
                and txs[0].transaction_date_l1 is not None
                and txs[0].transaction_date_l1.date() == disposal_date):
            return None
        bank_tx_id = txs[0].id
    return {"asset_id": asset_id, "voucher_id": move.id,
            "bank_transaction_id": bank_tx_id, "replayed": True}

@reads(AccountMoveLine.debit_l2)
@reads(AccountMoveLine.credit_l2)
@reads(models.BankTransaction.amount_l1)
@reads(models.BankTransaction.transaction_date_l1)
def read_fixed_asset_disposal_receipts(db, account_id, facts):
    """Batch the persisted evidence for the explicitly named original assets.

    Each fact is (asset_id, amount, disposal_date, bank_account_id).
    Results preserve input order, including repeated/invalid candidates.
    The caller establishes the same-account disposed asset card separately
    (its write/replay precondition or read_disposal_asset_presence). This
    verifies the exact original journal and bank receipt only; it never
    substitutes a receipt for a card or authorized operation.
    Scope is one actual ledger, and all active bank rows for each source
    are read even when the caller is displaying only part of a bank page.
    """
    from services.accounting_periods import _reversed_move_ids

    facts = tuple(facts)
    if not facts:
        return []
    ledger_id = get_existing_ledger_id(db, account_id)
    if ledger_id is None:
        return [None] * len(facts)

    # Bound each IN clause for SQLite builds with smaller parameter limits.
    asset_ids = list(dict.fromkeys(fact[0] for fact in facts))
    originals = defaultdict(list)
    bank_lines = defaultdict(list)
    active_txs = defaultdict(list)
    reversed_ids = set()
    for start in range(0, len(asset_ids), 500):
        batch = asset_ids[start:start + 500]
        moves = db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_type == EntityType.FIXED_ASSET_DISPOSAL.value,
            AccountMove.source_id.in_(batch),
            AccountMove.is_reversal.is_(False), AccountMove.state == "posted",
        ).all()
        for move in moves:
            originals[move.source_id].append(move)

        # Ambiguous originals already fail the common predicate, so their
        # vouchers cannot nominate any line or reversal for proof.
        move_ids = [originals[asset_id][0].id for asset_id in batch
                    if len(originals[asset_id]) == 1]
        if move_ids:
            reversed_ids.update(_reversed_move_ids(db, ledger_id, move_ids))
            lines = db.query(AccountMoveLine).join(
                LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
            ).filter(AccountMoveLine.move_id.in_(move_ids),
                     LedgerAccount.ledger_id == ledger_id,
                     LedgerAccount.code == BANK_DEPOSITS).all()
            for line in lines:
                bank_lines[line.move_id].append(line)

        txs = db.query(models.BankTransaction).filter(
            models.BankTransaction.account_id == account_id,
            models.BankTransaction.source_type == EntityType.FIXED_ASSET_DISPOSAL.value,
            models.BankTransaction.source_id.in_(batch),
            models.BankTransaction.is_reversed.is_(False),
        ).all()
        for tx in txs:
            active_txs[tx.source_id].append(tx)

    return [
        _disposal_receipt_from_evidence(
            asset_id, amount, disposal_date, bank_account_id,
            originals.get(asset_id, ()), reversed_ids, bank_lines,
            active_txs.get(asset_id, ()))
        for asset_id, amount, disposal_date, bank_account_id in facts
    ]

def read_fixed_asset_disposal_receipt(db, account_id, asset_id, amount, disposal_date, bank_account_id):
    """One original receipt through the identical batched evidence authority."""
    return read_fixed_asset_disposal_receipts(
        db, account_id, [(asset_id, amount, disposal_date, bank_account_id)])[0]
